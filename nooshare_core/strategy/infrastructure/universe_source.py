"""Compatibility re-export for ``nooshare_core.strategy.universes.source``."""

from nooshare_core.strategy.universes.source import *  # noqa: F401,F403
try:
    from nooshare_core.strategy.universes.source import __all__ as __all__
except ImportError:
    pass
