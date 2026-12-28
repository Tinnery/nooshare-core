"""Compatibility re-export for ``nooshare_core.strategy.universes.writer``."""

from nooshare_core.strategy.universes.writer import *  # noqa: F401,F403
try:
    from nooshare_core.strategy.universes.writer import __all__ as __all__
except ImportError:
    pass
