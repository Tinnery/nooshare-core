"""Compatibility re-export for ``nooshare_core.strategy.experiments.st_fact_reader``."""

from nooshare_core.strategy.experiments.st_fact_reader import *  # noqa: F401,F403
try:
    from nooshare_core.strategy.experiments.st_fact_reader import __all__ as __all__
except ImportError:
    pass
