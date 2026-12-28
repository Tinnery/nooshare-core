"""Compatibility re-export for ``nooshare_core.warehouse.repositories.market.data_loader``."""

from nooshare_core.warehouse.repositories.market.data_loader import *  # noqa: F401,F403
try:
    from nooshare_core.warehouse.repositories.market.data_loader import __all__ as __all__
except ImportError:
    pass
