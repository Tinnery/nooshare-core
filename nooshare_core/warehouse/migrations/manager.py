"""Unified migration manager for the two preserved DDL histories.

- ``warehouse`` history: original Warehouse revisions 0001.. and ledger
  ``public.warehouse_alembic_version``
- ``finance`` history: original Core revision 0001_finance_schema and ledger
  ``public.nooshare_core_alembic_version``
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from nooshare_core.config import PostgresConfig, load_settings
from nooshare_core.warehouse.database.engine import create_db_engine
from nooshare_core.warehouse.database.exceptions import DatabaseConfigurationError

MIGRATIONS_ROOT = Path(__file__).resolve().parent
HISTORIES = ("warehouse", "finance")
HISTORY_SCRIPT_LOCATIONS = {
    "warehouse": MIGRATIONS_ROOT / "warehouse_history",
    "finance": MIGRATIONS_ROOT / "finance_history",
}
HISTORY_VERSION_TABLES = {
    "warehouse": "warehouse_alembic_version",
    "finance": "nooshare_core_alembic_version",
}
DEFAULT_SCRIPT_LOCATION = HISTORY_SCRIPT_LOCATIONS["warehouse"]


def _build_config(
    history: str,
    postgres_config: PostgresConfig,
    *,
    script_location: str | Path | None = None,
    config_file: str | Path | None = None,
) -> Config:
    if history not in HISTORY_VERSION_TABLES:
        raise ValueError(f"unknown migration history {history!r}; expected {HISTORIES}")
    if config_file is not None:
        cfg = Config(str(config_file))
    else:
        cfg = Config()
        cfg.set_main_option(
            "script_location",
            str(script_location or HISTORY_SCRIPT_LOCATIONS[history]),
        )
        cfg.set_main_option("prepend_sys_path", ".")
        cfg.set_main_option("path_separator", "os")
        cfg.set_main_option("file_template", "%%(year)d%%(month).2d%%(day).2d_%%(rev)s_%%(slug)s")
    if script_location is not None:
        cfg.set_main_option("script_location", str(script_location))
    cfg.attributes["postgres_config"] = postgres_config
    cfg.attributes["history"] = history
    cfg.attributes["version_table"] = HISTORY_VERSION_TABLES[history]
    return cfg


class MigrationManager:
    """Alembic manager bound to one preserved history (default: warehouse)."""

    def __init__(
        self,
        postgres_config: PostgresConfig | None = None,
        *,
        history: str = "warehouse",
        script_location: str | Path | None = None,
        config_file: str | Path | None = None,
    ) -> None:
        if history not in HISTORY_VERSION_TABLES:
            raise ValueError(f"unknown migration history {history!r}; expected {HISTORIES}")
        self.history_name = history
        self.postgres_config = postgres_config or load_settings().postgres
        self.config = _build_config(
            history,
            self.postgres_config,
            script_location=script_location,
            config_file=config_file,
        )

    @property
    def version_table(self) -> str:
        return HISTORY_VERSION_TABLES[self.history_name]

    @property
    def script_directory(self) -> ScriptDirectory:
        return ScriptDirectory.from_config(self.config)

    def heads(self) -> list[str]:
        return list(self.script_directory.get_heads())

    def history_entries(self) -> list[dict[str, Any]]:
        script = self.script_directory
        heads = set(script.get_heads())
        revisions = list(script.walk_revisions("base", "heads"))
        items: list[dict[str, Any]] = []
        for revision in revisions:
            items.append(
                {
                    "revision": revision.revision,
                    "down_revision": revision.down_revision,
                    "doc": revision.doc,
                    "is_head": revision.revision in heads,
                    "is_base": revision.down_revision is None,
                }
            )
        return list(reversed(items))

    # Backwards-compatible name used by core CLI/tests
    def history(self) -> list[dict[str, Any]]:
        return self.history_entries()

    def current(self) -> dict[str, Any]:
        engine = create_db_engine(self.postgres_config)
        try:
            with engine.connect() as connection:
                context = MigrationContext.configure(
                    connection,
                    opts={
                        "version_table": self.version_table,
                        "version_table_schema": "public",
                    },
                )
                current_revision = context.get_current_revision()
                current_heads = list(context.get_current_heads())
        finally:
            engine.dispose()
        return {
            "history": self.history_name,
            "version_table": self.version_table,
            "current": current_revision,
            "current_heads": current_heads,
            "heads": self.heads(),
        }

    def _require_migration_write_authorization(self) -> None:
        if not self.postgres_config.migration_write_is_authorized:
            raise DatabaseConfigurationError(
                "Migrations require disposable test mode, or separate DDL authorization "
                "and exact target confirmation for a shared database"
            )

    def upgrade(self, revision: str = "head") -> None:
        self._require_migration_write_authorization()
        command.upgrade(self.config, revision)

    def downgrade(self, revision: str = "base") -> None:
        self._require_migration_write_authorization()
        command.downgrade(self.config, revision)

    def check(self) -> None:
        self.config.attributes["postgres_config"] = self.postgres_config
        command.check(self.config)

    def autogenerate(self, message: str, *, rev_id: str | None = None) -> None:
        self.config.attributes["postgres_config"] = self.postgres_config
        kwargs: dict[str, Any] = {"message": message, "autogenerate": True}
        if rev_id is not None:
            kwargs["rev_id"] = rev_id
        command.revision(self.config, **kwargs)


class UnifiedMigrationManager:
    """Single public entry point managing both preserved migration histories."""

    def __init__(self, postgres_config: PostgresConfig | None = None) -> None:
        self.postgres_config = postgres_config or load_settings().postgres
        self._managers = {
            name: MigrationManager(self.postgres_config, history=name)
            for name in HISTORIES
        }

    def for_history(self, history: str) -> MigrationManager:
        try:
            return self._managers[history]
        except KeyError:
            raise ValueError(
                f"unknown migration history {history!r}; expected {HISTORIES}"
            ) from None

    def status(self, history: str | None = None) -> dict[str, Any]:
        names = HISTORIES if history is None else (history,)
        return {name: self.for_history(name).current() for name in names}

    def history(self, history: str) -> list[dict[str, Any]]:
        return self.for_history(history).history_entries()

    def heads(self, history: str) -> list[str]:
        return self.for_history(history).heads()

    def upgrade(self, history: str | None = None, revision: str = "head") -> None:
        names = HISTORIES if history is None else (history,)
        for name in names:
            self.for_history(name).upgrade(revision)

    def downgrade(self, history: str | None = None, revision: str = "base") -> None:
        names = HISTORIES if history is None else (history,)
        for name in names:
            self.for_history(name).downgrade(revision)

    def check(self, history: str | None = None) -> None:
        names = HISTORIES if history is None else (history,)
        for name in names:
            self.for_history(name).check()


__all__ = [
    "DEFAULT_SCRIPT_LOCATION",
    "HISTORIES",
    "HISTORY_SCRIPT_LOCATIONS",
    "HISTORY_VERSION_TABLES",
    "MigrationManager",
    "UnifiedMigrationManager",
]
