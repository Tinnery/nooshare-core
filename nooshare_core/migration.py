"""Programmatic Alembic migration helpers used by the CLI and tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from nooshare_core.config import PostgresConfig, load_settings
from nooshare_core.database.exceptions import DatabaseConfigurationError
from nooshare_core.database.engine import create_db_engine

DEFAULT_SCRIPT_LOCATION = Path(__file__).resolve().parent / "migrations"


def build_alembic_config(
    postgres_config: PostgresConfig | None = None,
    *,
    script_location: str | Path | None = None,
    config_file: str | Path | None = None,
) -> Config:
    """Build an Alembic Config with unified database settings injected in memory."""
    if config_file is not None:
        cfg = Config(str(config_file))
    else:
        cfg = Config()
        cfg.set_main_option("script_location", str(script_location or DEFAULT_SCRIPT_LOCATION))
        cfg.set_main_option("prepend_sys_path", ".")
        cfg.set_main_option("path_separator", "os")
        cfg.set_main_option("file_template", "%%(year)d%%(month).2d%%(day).2d_%%(rev)s_%%(slug)s")
    if script_location is not None:
        cfg.set_main_option("script_location", str(script_location))
    cfg.attributes["postgres_config"] = postgres_config or load_settings().postgres
    return cfg


class MigrationManager:
    """Thin wrapper around real Alembic commands for nooshare-core."""

    def __init__(
        self,
        postgres_config: PostgresConfig | None = None,
        *,
        script_location: str | Path | None = None,
        config_file: str | Path | None = None,
    ) -> None:
        self.postgres_config = postgres_config or load_settings().postgres
        self.config = build_alembic_config(
            self.postgres_config,
            script_location=script_location,
            config_file=config_file,
        )

    @property
    def script_directory(self) -> ScriptDirectory:
        return ScriptDirectory.from_config(self.config)

    def heads(self) -> list[str]:
        return list(self.script_directory.get_heads())

    def history(self) -> list[dict[str, Any]]:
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

    def current(self) -> dict[str, Any]:
        engine = create_db_engine(self.postgres_config)
        try:
            with engine.connect() as connection:
                context = MigrationContext.configure(
                    connection,
                    opts={
                        "version_table": "nooshare_core_alembic_version",
                        "version_table_schema": "public",
                    },
                )
                current_revision = context.get_current_revision()
                current_heads = list(context.get_current_heads())
        finally:
            engine.dispose()
        return {
            "current": current_revision,
            "current_heads": current_heads,
            "heads": self.heads(),
        }

    def _require_migration_write_authorization(self) -> None:
        if (
            self.postgres_config.environment == "primary"
            and not self.postgres_config.primary_write_is_authorized
        ):
            raise DatabaseConfigurationError(
                "Primary migrations require separate authorization and "
                "NOOSHARE_CONFIRM_PRIMARY_WRITE=nooshare"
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
