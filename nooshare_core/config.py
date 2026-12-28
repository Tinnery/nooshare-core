"""Unified application settings and the single PostgreSQL target contract."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_DATABASE = "nooshare_dev"
PRIMARY_DATABASE = "nooshare"
TEST_DATABASE_PREFIX = "nooshare_test_"

# Compatibility constants for the dedicated primary-database inspection path.
EXPECTED_DATABASE = PRIMARY_DATABASE
EXPECTED_USER = "nooshare"


class PostgresConfig(BaseSettings):
    """The sole PostgreSQL target selector used by every Core module.

    NOOSHARE_ENV is mandatory. PGDATABASE is accepted only as a legacy
    consistency assertion; it can never select or override the target.
    """

    model_config = SettingsConfigDict(
        env_prefix="",
        env_file=".env",
        env_file_encoding="utf-8",
        populate_by_name=True,
        extra="ignore",
    )

    environment: Literal["dev", "primary", "test"] = Field(
        validation_alias="NOOSHARE_ENV"
    )
    host: str = Field(default="localhost", validation_alias="PGHOST")
    port: int = Field(default=5432, validation_alias="PGPORT")
    user: str = Field(default="nooshare", validation_alias="PGUSER")
    password: str = Field(default="", validation_alias="PGPASSWORD", repr=False)
    connect_timeout: int = Field(default=10, validation_alias="PGCONNECT_TIMEOUT")

    # The database field is programmatic-only for disposable fixture construction.
    # NOOSHARE_TEST_DATABASE is the only environment input accepted for test.
    database: str | None = Field(default=None, repr=False)
    test_database: str = Field(
        default="", validation_alias="NOOSHARE_TEST_DATABASE", repr=False
    )
    legacy_database: str = Field(default="", validation_alias="PGDATABASE", repr=False)

    primary_write_authorized: str = Field(
        default="", validation_alias="NOOSHARE_PRIMARY_WRITE_AUTHORIZED", repr=False
    )
    primary_write_confirmation: str = Field(
        default="", validation_alias="NOOSHARE_CONFIRM_PRIMARY_WRITE", repr=False
    )
    dev_ddl_authorized: str = Field(
        default="", validation_alias="NOOSHARE_DEV_DDL_AUTHORIZED", repr=False
    )
    dev_ddl_confirmation: str = Field(
        default="", validation_alias="NOOSHARE_CONFIRM_DEV_DDL", repr=False
    )

    @model_validator(mode="after")
    def validate_database_target(self) -> "PostgresConfig":
        if self.environment == "dev":
            selected_database = DEV_DATABASE
        elif self.environment == "primary":
            selected_database = PRIMARY_DATABASE
        else:
            selected_database = self.database or self.test_database
            if (
                not selected_database.startswith(TEST_DATABASE_PREFIX)
                or len(selected_database) == len(TEST_DATABASE_PREFIX)
            ):
                raise ValueError(
                    "test environment requires an explicit nooshare_test_* database"
                )
            if self.test_database and self.test_database != selected_database:
                raise ValueError(
                    "database argument conflicts with NOOSHARE_TEST_DATABASE"
                )

        if self.database and self.database != selected_database:
            raise ValueError(
                "database argument conflicts with the NOOSHARE_ENV-selected target"
            )
        if self.test_database and self.test_database != selected_database:
            raise ValueError(
                "NOOSHARE_TEST_DATABASE conflicts with the NOOSHARE_ENV-selected target"
            )
        if self.legacy_database and self.legacy_database != selected_database:
            raise ValueError(
                "PGDATABASE conflicts with NOOSHARE_ENV; remove the legacy selector"
            )

        object.__setattr__(self, "database", selected_database)
        return self

    @property
    def primary_write_is_authorized(self) -> bool:
        return (
            self.environment == "primary"
            and self.primary_write_authorized == "1"
            and self.primary_write_confirmation == PRIMARY_DATABASE
        )

    @property
    def dev_ddl_is_authorized(self) -> bool:
        return (
            self.environment == "dev"
            and self.dev_ddl_authorized == "1"
            and self.dev_ddl_confirmation == DEV_DATABASE
        )

    @property
    def migration_write_is_authorized(self) -> bool:
        if self.environment == "test":
            return True
        if self.environment == "dev":
            return self.dev_ddl_is_authorized
        return self.primary_write_is_authorized

    @property
    def dsn(self) -> str:
        auth = f"{self.user}:{self.password}@" if self.password else f"{self.user}@"
        return f"postgresql://{auth}{self.host}:{self.port}/{self.database}"

    def psycopg_kwargs(self) -> dict[str, Any]:
        """Return connection kwargs without changing the selected target."""
        kwargs: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": self.password or None,
            "dbname": self.database,
        }
        if self.connect_timeout > 0:
            kwargs["connect_timeout"] = self.connect_timeout
        return kwargs

    def sqlalchemy_url(self) -> str:
        """Return a SQLAlchemy 2.x URL for the canonical target."""
        user = quote(self.user, safe="")
        auth = f"{user}:{quote(self.password, safe='')}" if self.password else user
        return f"postgresql+psycopg://{auth}@{self.host}:{self.port}/{self.database}"

    def safe_summary(self) -> dict[str, Any]:
        """Return only non-sensitive configuration state."""
        return {
            "environment": self.environment,
            "database": self.database,
            "host_configured": bool(self.host),
            "port_configured": 1 <= self.port <= 65535,
            "user_configured": bool(self.user),
            "password_configured": bool(self.password),
            "primary_write_authorized": self.primary_write_is_authorized,
            "dev_ddl_authorized": self.dev_ddl_is_authorized,
        }


class RustFSConfig(BaseSettings):
    """RustFS (S3-compatible) connection configuration."""

    model_config = SettingsConfigDict(env_prefix="RUSTFS_", extra="ignore")

    endpoint: str = "http://localhost:9000"
    access_key: str = Field(default="", repr=False)
    secret_key: str = Field(default="", repr=False)
    bucket: str = "nooshare"
    region: str = "us-east-1"
    verify_ssl: bool = True
    connect_timeout: float = 10.0
    read_timeout: float = 60.0
    addressing_style: str = "path"

    def safe_summary(self) -> dict[str, Any]:
        return {
            "endpoint_configured": bool(self.endpoint),
            "bucket_configured": bool(self.bucket),
            "region_configured": bool(self.region),
            "access_key_configured": bool(self.access_key),
            "secret_key_configured": bool(self.secret_key),
        }


class Settings(BaseSettings):
    """NooShare Core global configuration root."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    postgres: PostgresConfig = Field(default_factory=PostgresConfig)
    rustfs: RustFSConfig = Field(default_factory=RustFSConfig)


def load_settings() -> Settings:
    """Load global settings; PostgreSQL target selection remains in PostgresConfig."""
    return Settings()
