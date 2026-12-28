"""Compatibility facade for the unified warehouse migration manager."""

from nooshare_core.warehouse.migrations.manager import (
    DEFAULT_SCRIPT_LOCATION,
    HISTORIES,
    HISTORY_SCRIPT_LOCATIONS,
    HISTORY_VERSION_TABLES,
    MigrationManager,
    UnifiedMigrationManager,
)

__all__ = [
    "DEFAULT_SCRIPT_LOCATION",
    "HISTORIES",
    "HISTORY_SCRIPT_LOCATIONS",
    "HISTORY_VERSION_TABLES",
    "MigrationManager",
    "UnifiedMigrationManager",
]
