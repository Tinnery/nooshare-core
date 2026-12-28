"""Compatibility re-export for ``nooshare_core.strategy.signals.history``."""

from nooshare_core.strategy.signals.history import *  # noqa: F401,F403
try:
    from nooshare_core.strategy.signals.history import __all__ as __all__
except ImportError:
    pass
