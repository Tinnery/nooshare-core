"""Warehouse-specific settings backed by the Core PostgreSQL configuration.

This module retains API/logging compatibility only. It does not define a
second PostgreSQL target selector or a separate database URL.
"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from nooshare_core.config import PostgresConfig, load_settings


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    warehouse_log_level: str = Field(default="INFO", validation_alias="WAREHOUSE_LOG_LEVEL")
    warehouse_api_secret_key: str = Field(
        default="", validation_alias="WAREHOUSE_API_SECRET_KEY", repr=False
    )

    @property
    def postgres(self) -> PostgresConfig:
        return load_settings().postgres

    @property
    def warehouse_environment(self) -> str:
        environment = self.postgres.environment
        return "development" if environment == "dev" else environment

    @property
    def warehouse_pg_host(self) -> str:
        return self.postgres.host

    @property
    def warehouse_pg_port(self) -> int:
        return self.postgres.port

    @property
    def warehouse_pg_database(self) -> str:
        return str(self.postgres.database)

    @property
    def warehouse_pg_user(self) -> str:
        return self.postgres.user

    @property
    def warehouse_pg_password(self) -> str:
        return self.postgres.password

    @property
    def database_url(self) -> str:
        return self.postgres.sqlalchemy_url()


@lru_cache
def get_settings() -> Settings:
    return Settings()


# Back-compat constant used by cli.py logging bootstrap.
LOG_LEVEL = get_settings().warehouse_log_level
