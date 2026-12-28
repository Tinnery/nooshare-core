"""Compatibility re-export for ``nooshare_core.strategy.universes.reader``."""

from nooshare_core.strategy.universes.reader import *  # noqa: F401,F403
try:
    from nooshare_core.strategy.universes.reader import __all__ as __all__
except ImportError:
    pass
